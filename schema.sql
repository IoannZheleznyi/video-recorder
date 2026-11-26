-- companies: imported from CSV (POST /upload_companies) and enriched by enrich_companies.py.
-- Idempotent: it is executed by web_service.py at every start (CREATE ... IF NOT EXISTS).
--
-- status: NULL = pending (imported, not processed yet)
--         0 OK                       Impressum parsed AND address complete
--         1 NO_IMPRESSUM_LINK_FOUND  home page has no Impressum/Imprint link
--         2 PARSING_FAILED           Impressum parsed but no fields detected
--         3 ADDRESS_INCOMPLETE       postcode/city/street/house_no not all filled
--         4 ERROR                    unreachable, HTTP 4xx/5xx, DeepSeek API error
--         5 NO_WEBSITE               web column is empty
CREATE TABLE IF NOT EXISTS companies (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    language TEXT,
    country TEXT,
    postcode TEXT,
    city TEXT,
    street TEXT,
    house_no TEXT,
    web TEXT,
    status INTEGER,
    impressum_url TEXT,
    legal_name TEXT,
    postal_address TEXT,
    handelsregister TEXT,
    vat_number TEXT,
    phone TEXT,
    email TEXT,
    responsible_person TEXT,
    raw_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS companies_status_idx ON companies (status);