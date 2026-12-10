BEGIN;

CREATE TABLE public.sales_facts (
    sale_id bigint PRIMARY KEY,
    sale_date date NOT NULL,
    company text NOT NULL,
    currency text NOT NULL,
    region text,
    category text NOT NULL,
    product text NOT NULL,
    quantity integer NOT NULL,
    revenue numeric(12, 2) NOT NULL,
    cost numeric(12, 2) NOT NULL
);

INSERT INTO public.sales_facts (
    sale_id,
    sale_date,
    company,
    currency,
    region,
    category,
    product,
    quantity,
    revenue,
    cost
) VALUES
    (1,  DATE '2026-01-05', 'Acme', 'KRW', 'Seoul',   'Hardware', 'Router',       2, 300.00, 180.00),
    (2,  DATE '2026-01-12', 'Acme', 'KRW', 'Busan',   'Software', 'License',      5, 500.00, 100.00),
    (3,  DATE '2026-01-20', 'Beta', 'KRW', 'Seoul',   'Software', 'Support',      3, 450.00, 150.00),
    (4,  DATE '2026-02-02', 'Acme', 'KRW', 'Incheon', 'Hardware', 'Sensor',       4, 280.00, 160.00),
    (5,  DATE '2026-02-10', 'Beta', 'KRW', 'Seoul',   'Hardware', 'Gateway',      1, 220.00, 140.00),
    (6,  DATE '2026-02-14', 'Acme', 'KRW', 'Busan',   'Hardware', 'Terminal',     2, 260.00, 170.00),
    (7,  DATE '2026-02-18', 'Beta', 'KRW', 'Incheon', 'Software', 'Analytics',    6, 720.00, 240.00),
    (8,  DATE '2026-03-01', 'Acme', 'KRW', 'Seoul',   'Software', 'Renewal',      4, 400.00,  80.00),
    (9,  DATE '2026-03-03', 'Beta', 'KRW', 'Busan',   'Services', 'Installation', 1, 180.00,  60.00),
    (10, DATE '2026-03-08', 'Acme', 'KRW', NULL,      'Services', 'Unassigned',   2,  90.00,  40.00),
    (11, DATE '2026-03-10', 'Beta', 'KRW', '',        'Services', 'Online',       3, 120.00,  50.00),
    (12, DATE '2026-03-15', 'Acme', 'KRW', 'Incheon', 'Hardware', 'Controller',   2, 310.00, 190.00);

COMMIT;
