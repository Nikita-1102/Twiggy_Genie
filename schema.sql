-- Twiggy Genie schema (ARCHITECTURE.md section 5).
-- Idempotent by design: every statement uses IF NOT EXISTS, so re-running
-- this file against an existing database is safe.

CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name          TEXT,
    diet          TEXT NOT NULL CHECK (diet IN ('veg', 'jain', 'eggetarian', 'nonveg')),
    allergens     TEXT[] NOT NULL DEFAULT '{}',
    city          TEXT,
    address       TEXT,
    lat           DOUBLE PRECISION,
    lng           DOUBLE PRECISION,
    budget        INTEGER,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS restaurants (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    city         TEXT NOT NULL,
    cuisine      TEXT,
    description  TEXT,
    lat          DOUBLE PRECISION,
    lng          DOUBLE PRECISION,
    rating       DOUBLE PRECISION,
    open_hours   TEXT,
    is_open      BOOLEAN NOT NULL,
    price_band   INTEGER CHECK (price_band BETWEEN 1 AND 4)
);

CREATE TABLE IF NOT EXISTS dishes (
    id             TEXT PRIMARY KEY,
    restaurant_id  TEXT NOT NULL REFERENCES restaurants(id),
    name           TEXT NOT NULL,
    veg_type       TEXT NOT NULL CHECK (veg_type IN ('veg', 'egg', 'nonveg')),
    jain_friendly  BOOLEAN NOT NULL DEFAULT FALSE,
    spice_level    INTEGER NOT NULL CHECK (spice_level BETWEEN 0 AND 5),
    allergens      TEXT[] NOT NULL DEFAULT '{}',
    price          INTEGER NOT NULL CHECK (price > 0),
    prep_minutes   INTEGER NOT NULL CHECK (prep_minutes >= 0),
    rating         DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_restaurants_city ON restaurants(city);
CREATE INDEX IF NOT EXISTS idx_restaurants_cuisine ON restaurants(cuisine);
CREATE INDEX IF NOT EXISTS idx_restaurants_is_open ON restaurants(is_open);
CREATE INDEX IF NOT EXISTS idx_dishes_restaurant_id ON dishes(restaurant_id);
CREATE INDEX IF NOT EXISTS idx_dishes_allergens ON dishes USING GIN (allergens);

CREATE TABLE IF NOT EXISTS carts (
    id            BIGSERIAL PRIMARY KEY,
    user_id       BIGINT NOT NULL REFERENCES users(id),
    restaurant_id TEXT REFERENCES restaurants(id),
    status        TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'CONVERTED', 'ABANDONED')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Exactly one ACTIVE cart per user (converted/abandoned carts may coexist in history).
CREATE UNIQUE INDEX IF NOT EXISTS uq_carts_one_active_per_user
    ON carts(user_id) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS cart_items (
    cart_id    BIGINT NOT NULL REFERENCES carts(id) ON DELETE CASCADE,
    dish_id    TEXT NOT NULL REFERENCES dishes(id),
    quantity   INTEGER NOT NULL CHECK (quantity > 0),
    unit_price INTEGER NOT NULL CHECK (unit_price > 0),
    PRIMARY KEY (cart_id, dish_id)
);

CREATE TABLE IF NOT EXISTS confirmations (
    id         UUID PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES users(id),
    cart_id    BIGINT NOT NULL REFERENCES carts(id),
    cart_hash  TEXT NOT NULL,
    total      INTEGER NOT NULL CHECK (total >= 0),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at    TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS orders (
    id                BIGSERIAL PRIMARY KEY,
    user_id           BIGINT NOT NULL REFERENCES users(id),
    restaurant_id     TEXT NOT NULL REFERENCES restaurants(id),
    confirmation_id   UUID UNIQUE REFERENCES confirmations(id),
    status            TEXT NOT NULL DEFAULT 'PLACED' CHECK (status IN
                        ('PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED')),
    items             JSONB NOT NULL,
    total             INTEGER NOT NULL CHECK (total >= 0),
    delivery_address  TEXT,
    eta_minutes       INTEGER,
    placed_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS order_events (
    id        BIGSERIAL PRIMARY KEY,
    order_id  BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    status    TEXT NOT NULL CHECK (status IN
                ('PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED')),
    at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (order_id, status)
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE,
    source      TEXT NOT NULL CHECK (source IN ('web', 'eval')),
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
