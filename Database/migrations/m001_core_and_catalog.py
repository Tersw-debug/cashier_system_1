from Database.migrations.helpers import TS, TS_UPDATED, TABLE_OPTS

VERSION = 1
DESCRIPTION = "Core, security and catalog (MySQL 8)"


def apply(c):
    # NOTE: MySQL ignores inline "REFERENCES"; every foreign key is an
    # explicit FOREIGN KEY clause.
    statements = [

        # ==============================================================
        # SETTINGS
        # ==============================================================

        f"""CREATE TABLE settings (
            `key` VARCHAR(100) NOT NULL PRIMARY KEY,
            `value` TEXT,
            updated_at {TS_UPDATED}
        ) {TABLE_OPTS}""",

        # ==============================================================
        # SECURITY
        # ==============================================================

        f"""CREATE TABLE roles (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL UNIQUE,
            description VARCHAR(255),
            is_system TINYINT(1) NOT NULL DEFAULT 0,
            created_at {TS},
            updated_at {TS_UPDATED}
        ) {TABLE_OPTS}""",

        f"""CREATE TABLE permissions (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            code VARCHAR(100) NOT NULL UNIQUE,
            description VARCHAR(255)
        ) {TABLE_OPTS}""",

        f"""CREATE TABLE role_permissions (
            role_id INT NOT NULL,
            permission_id INT NOT NULL,
            PRIMARY KEY (role_id, permission_id),
            FOREIGN KEY (role_id)
                REFERENCES roles(id) ON DELETE CASCADE,
            FOREIGN KEY (permission_id)
                REFERENCES permissions(id) ON DELETE CASCADE
        ) {TABLE_OPTS}""",

        f"""CREATE TABLE users (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(100) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            full_name VARCHAR(150),
            role_id INT NOT NULL,
            is_active TINYINT(1) NOT NULL DEFAULT 1,
            must_change_password TINYINT(1) NOT NULL DEFAULT 0,
            last_login_at DATETIME NULL,
            created_at {TS},
            updated_at {TS_UPDATED},
            FOREIGN KEY (role_id) REFERENCES roles(id)
        ) {TABLE_OPTS}""",

        f"""CREATE TABLE audit_log (
            id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            created_at {TS},
            user_id INT NULL,
            action VARCHAR(100) NOT NULL,
            entity VARCHAR(100) NOT NULL,
            entity_id BIGINT NULL,
            old_values MEDIUMTEXT,
            new_values MEDIUMTEXT,
            note TEXT,
            FOREIGN KEY (user_id)
                REFERENCES users(id) ON DELETE SET NULL
        ) {TABLE_OPTS}""",

        "CREATE INDEX idx_audit_entity ON audit_log(entity, entity_id)",
        "CREATE INDEX idx_audit_created ON audit_log(created_at)",

        # ==============================================================
        # CATALOG
        # ==============================================================

        f"""CREATE TABLE units (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL UNIQUE,
            symbol VARCHAR(20),
            is_active TINYINT(1) NOT NULL DEFAULT 1,
            created_at {TS},
            updated_at {TS_UPDATED}
        ) {TABLE_OPTS}""",

        # ==============================================================
        # RAW MATERIALS
        # ==============================================================

        f"""CREATE TABLE raw_materials (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,

            sku VARCHAR(100) UNIQUE,
            name VARCHAR(255) NOT NULL,
            description TEXT,

            unit_id INT NOT NULL,

            -- Purchase/acquisition cost per unit, stored in minor units.
            unit_cost BIGINT NOT NULL DEFAULT 0,

            -- Fixed profit per unit of this raw material, in minor units.
            -- This is not a percentage.
            unit_profit BIGINT NOT NULL DEFAULT 0,

            is_active TINYINT(1) NOT NULL DEFAULT 1,

            created_at {TS},
            updated_at {TS_UPDATED},

            active_name VARCHAR(255)
                GENERATED ALWAYS AS (
                    IF(is_active = 1, name, NULL)
                ) VIRTUAL INVISIBLE,

            UNIQUE KEY uq_raw_materials_active_name (active_name),

            CONSTRAINT chk_raw_materials_cost
                CHECK (unit_cost >= 0),

            CONSTRAINT chk_raw_materials_profit
                CHECK (unit_profit >= 0),

            FOREIGN KEY (unit_id)
                REFERENCES units(id) ON DELETE RESTRICT

        ) {TABLE_OPTS}""",

        # ==============================================================
        # SECTIONS
        # ==============================================================

        # Section names are unique PER PARENT.
        # parent_key makes root sections comparable because MySQL treats
        # NULLs as distinct in unique indexes.

        f"""CREATE TABLE sections (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(150) NOT NULL,
            parent_id INT NULL,
            sort_order INT NOT NULL DEFAULT 0,
            is_active TINYINT(1) NOT NULL DEFAULT 1,
            created_at {TS},
            updated_at {TS_UPDATED},

            parent_key INT GENERATED ALWAYS AS (
                IFNULL(parent_id, 0)
            ) VIRTUAL INVISIBLE,

            UNIQUE KEY ux_sections_parent_name (parent_key, name),

            FOREIGN KEY (parent_id)
                REFERENCES sections(id) ON DELETE RESTRICT
        ) {TABLE_OPTS}""",

        # ==============================================================
        # PRODUCTS
        # ==============================================================

        # cost_price_mode:
        #   manual = use products.cost_price for inventory cost.
        #   bom    = calculate inventory cost from raw-material costs.
        #
        # sell_price_mode:
        #   manual = use products.sell_price.
        #   bom    = calculate selling price from BOM cost + raw material
        #            profits + products.additional_cost.
        #
        # additional_cost is a fixed product-level amount. It is not
        # multiplied by BOM quantities.

        f"""CREATE TABLE products (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,

            sku VARCHAR(100) UNIQUE,
            name VARCHAR(255) NOT NULL,
            description TEXT,

            section_id INT NULL,
            unit_id INT NULL,

            color CHAR(7) NULL,

            -- Manual inventory cost, stored in minor units.
            cost_price BIGINT NOT NULL DEFAULT 0,

            -- Manual selling price, stored in minor units.
            sell_price BIGINT NOT NULL,

            -- Inventory cost calculation mode.
            cost_price_mode ENUM('manual', 'bom')
                NOT NULL DEFAULT 'manual',

            -- Selling price calculation mode.
            sell_price_mode ENUM('manual', 'bom')
                NOT NULL DEFAULT 'manual',

            -- Fixed extra product-level cost per finished-product unit.
            -- Does not depend on BOM quantities.
            additional_cost BIGINT NOT NULL DEFAULT 0,

            -- Fixed product-level profit per finished-product unit.
            -- Added to the calculated BOM selling price.
            -- Does not depend on BOM quantities or raw-material profits.
            additional_profit BIGINT NOT NULL DEFAULT 0,

            min_quantity DECIMAL(18,3) NOT NULL DEFAULT 0,

            track_stock TINYINT(1) NOT NULL DEFAULT 1,
            is_active TINYINT(1) NOT NULL DEFAULT 1,

            created_at {TS},
            updated_at {TS_UPDATED},

            active_name VARCHAR(255)
                GENERATED ALWAYS AS (
                    IF(is_active = 1, name, NULL)
                ) VIRTUAL INVISIBLE,

            UNIQUE KEY uq_products_active_name (active_name),

            CONSTRAINT chk_products_color
                CHECK (
                    color IS NULL
                    OR color REGEXP '^#[0-9A-Fa-f]{{6}}$'
                ),

            CONSTRAINT chk_products_cost
                CHECK (cost_price >= 0),

            CONSTRAINT chk_products_sell
                CHECK (sell_price >= 0),

            CONSTRAINT chk_products_additional_cost
                CHECK (additional_cost >= 0),

            CONSTRAINT chk_products_additional_profit
                CHECK (additional_profit >= 0),

            FOREIGN KEY (section_id)
                REFERENCES sections(id) ON DELETE SET NULL,

            FOREIGN KEY (unit_id)
                REFERENCES units(id)
        ) {TABLE_OPTS}""",

        # ==============================================================
        # BILL OF MATERIALS
        # ==============================================================

        f"""CREATE TABLE product_bom (
            id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,

            product_id INT NOT NULL,
            raw_material_id INT NOT NULL,

            quantity DECIMAL(18,6) NOT NULL,

            -- Whether the POS must ask the cashier for this raw material's
            -- actual quantity when selling the finished product.
            dynamic_entry TINYINT(1) NOT NULL DEFAULT 0,

            created_at {TS},
            updated_at {TS_UPDATED},

            UNIQUE KEY uq_product_bom (
                product_id,
                raw_material_id
            ),

            KEY idx_product_bom_material (raw_material_id),

            CONSTRAINT chk_product_bom_quantity
                CHECK (quantity > 0),

            CONSTRAINT chk_product_bom_dynamic_entry
                CHECK (dynamic_entry IN (0, 1)),

            FOREIGN KEY (product_id)
                REFERENCES products(id) ON DELETE CASCADE,

            FOREIGN KEY (raw_material_id)
                REFERENCES raw_materials(id) ON DELETE RESTRICT

        ) {TABLE_OPTS}""",

        # ==============================================================
        # PRODUCT PRICE SUMMARY VIEW
        # ==============================================================

        # This view calculates BOM costs and selling prices dynamically.
        #
        # Changing raw_materials.unit_cost or unit_profit automatically
        # changes the price of every finished product that uses it.
        #
        # products.additional_cost remains fixed until edited.
        #
        # Inventory cost and selling price are deliberately calculated
        # separately: raw material profit is not inventory acquisition cost.

        """
        CREATE OR REPLACE VIEW product_price_summary AS

        SELECT
            p.id AS product_id,
            p.name,

            p.cost_price_mode,
            p.sell_price_mode,

            p.cost_price AS manual_cost_price,
            p.sell_price AS manual_sell_price,

            p.additional_cost,
            p.additional_profit,

            COALESCE(bom.bom_line_count, 0) AS bom_line_count,

            -- Actual raw material costs.
            COALESCE(bom.material_cost, 0)
                AS calculated_material_cost,

            -- Dynamic raw material profit calculated from BOM quantities.
            COALESCE(bom.material_profit, 0)
                AS calculated_raw_material_profit,

            -- BOM cost plus raw-material profit.
            CASE
                WHEN COALESCE(bom.bom_line_count, 0) > 0
                THEN
                    COALESCE(bom.material_cost, 0)
                    + COALESCE(bom.material_profit, 0)
                ELSE 0
            END AS calculated_bom_base_price,

            -- Complete calculated selling price:
            -- Material cost
            -- + Raw material profit
            -- + Fixed additional cost
            -- + Fixed product profit.
            CASE
                WHEN COALESCE(bom.bom_line_count, 0) > 0
                THEN
                    COALESCE(bom.material_cost, 0)
                    + COALESCE(bom.material_profit, 0)
                    + p.additional_cost
                    + p.additional_profit
                ELSE 0
            END AS calculated_bom_price,

            -- Effective inventory cost.
            -- Raw material profit and product profit are excluded.
            CASE
                WHEN p.cost_price_mode = 'bom'
                THEN COALESCE(bom.material_cost, 0)
                ELSE p.cost_price
            END AS effective_cost_price,

            -- Effective selling price.
            CASE
                WHEN p.sell_price_mode = 'bom'
                THEN
                    CASE
                        WHEN COALESCE(bom.bom_line_count, 0) > 0
                        THEN
                            COALESCE(bom.material_cost, 0)
                            + COALESCE(bom.material_profit, 0)
                            + p.additional_cost
                            + p.additional_profit
                        ELSE 0
                    END
                ELSE p.sell_price
            END AS effective_sell_price

        FROM products AS p

        LEFT JOIN (
            SELECT
                pb.product_id,

                COUNT(*) AS bom_line_count,

                -- Actual raw material acquisition costs.
                ROUND(
                    SUM(pb.quantity * rm.unit_cost),
                    0
                ) AS material_cost,

                -- Dynamic raw material profit:
                -- BOM quantity multiplied by raw material unit profit.
                ROUND(
                    SUM(pb.quantity * rm.unit_profit),
                    0
                ) AS material_profit

            FROM product_bom AS pb

            INNER JOIN raw_materials AS rm
                ON rm.id = pb.raw_material_id

            GROUP BY pb.product_id

        ) AS bom
            ON bom.product_id = p.id

        """,

        # ==============================================================
        # PRODUCT BARCODES
        # ==============================================================

        f"""CREATE TABLE product_barcodes (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            product_id INT NOT NULL,
            barcode VARCHAR(64) NOT NULL UNIQUE,
            is_primary TINYINT(1) NOT NULL DEFAULT 0,
            FOREIGN KEY (product_id)
                REFERENCES products(id) ON DELETE CASCADE
        ) {TABLE_OPTS}""",
    ]

    # Execute schema creation.
    for sql in statements:
        c.execute(sql)

    # ==============================================================
    # SEED DATA
    # ==============================================================

    permissions = [
        ("users.manage", "Create, edit and disable users"),
        ("roles.manage", "Manage roles and permissions"),
        ("settings.manage", "Change company settings"),
        ("audit.view", "View the audit log"),
        ("products.view", "View products"),
        ("products.create", "Add products"),
        ("products.edit", "Edit products and prices"),
        ("products.delete", "Deactivate products"),
        ("sections.manage", "Manage sections"),
    ]

    c.executemany(
        "INSERT INTO permissions (code, description) VALUES (%s, %s)",
        permissions,
    )

    c.execute(
        "INSERT INTO roles (name, description, is_system) "
        "VALUES ('Admin', 'Full access', 1)"
    )
    admin_role = c.lastrowid

    c.execute(
        "INSERT INTO roles (name, description, is_system) "
        "VALUES ('Cashier', 'Sales only', 1)"
    )
    cashier_role = c.lastrowid

    c.execute("SELECT id, code FROM permissions")
    perm_ids = {code: pid for pid, code in c.fetchall()}

    for pid in perm_ids.values():
        c.execute(
            "INSERT INTO role_permissions VALUES (%s, %s)",
            (admin_role, pid),
        )

    c.execute(
        "INSERT INTO role_permissions VALUES (%s, %s)",
        (cashier_role, perm_ids["products.view"]),
    )

    c.execute(
        "INSERT INTO units (name, symbol) VALUES ('قطعة', 'pcs')"
    )

    c.executemany(
        "INSERT INTO settings (`key`, `value`) VALUES (%s, %s)",
        [
            ("company_name", ""),
            ("currency_symbol", ""),
            ("currency_decimals", "2"),
        ],
    )