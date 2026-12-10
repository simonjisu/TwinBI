-- Hand-authored inputs. This file never reads the oracle or product code.
CREATE TABLE cost_facts (
    case_id text NOT NULL, row_id integer NOT NULL,
    company text NOT NULL, product text NOT NULL, period date NOT NULL,
    quantity numeric(18,4) NOT NULL, revenue numeric(18,4) NOT NULL,
    cost numeric(18,4), currency text NOT NULL, unit text NOT NULL,
    cost_basis text NOT NULL, closed boolean NOT NULL,
    PRIMARY KEY (case_id, row_id)
);
INSERT INTO cost_facts VALUES
('base',1,'한빛상품','A','2026-01-01',100,18000,10000,'KRW','ea','invoice_line_cogs',true),
('base',2,'한빛상품','A','2026-02-01',20,4000,1800,'KRW','ea','invoice_line_cogs',true),
('base',3,'한빛상품','A','2026-02-01',60,12000,7800,'KRW','ea','invoice_line_cogs',true),
('base',4,'한빛상품','B','2026-01-01',50,15000,10000,'KRW','ea','invoice_line_cogs',true),
('base',5,'한빛상품','B','2026-02-01',70,21000,14700,'KRW','ea','invoice_line_cogs',true),
('actual_zero',1,'한빛상품','A','2026-02-01',2,100,0,'KRW','ea','invoice_line_cogs',true),
('null_cost',1,'한빛상품','A','2026-02-01',2,100,NULL,'KRW','ea','invoice_line_cogs',true),
('zero_revenue',1,'한빛상품','A','2026-02-01',2,0,20,'KRW','ea','invoice_line_cogs',true),
('zero_quantity',1,'한빛상품','A','2026-02-01',0,100,20,'KRW','ea','invoice_line_cogs',true),
('return',1,'한빛상품','A','2026-02-01',-2,-100,-20,'KRW','ea','invoice_line_cogs',true),
('unclosed',1,'한빛상품','A','2026-02-01',2,100,20,'KRW','ea','invoice_line_cogs',false),
('missing_period',1,'한빛상품','A','2026-02-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('unit_mismatch',1,'한빛상품','A','2026-01-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('unit_mismatch',2,'한빛상품','A','2026-02-01',2,100,20,'KRW','kg','invoice_line_cogs',true),
('currency_mismatch',1,'한빛상품','A','2026-01-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('currency_mismatch',2,'한빛상품','A','2026-02-01',2,100,20,'USD','ea','invoice_line_cogs',true),
('basis_mismatch',1,'한빛상품','A','2026-01-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('basis_mismatch',2,'한빛상품','A','2026-02-01',2,100,20,'KRW','ea','purchase_price',true),
('company_mismatch',1,'한빛상품','A','2026-01-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('company_mismatch',2,'다른회사','A','2026-02-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('new_product',1,'한빛상품','A','2026-01-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('new_product',2,'한빛상품','A','2026-02-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('new_product',3,'한빛상품','C','2026-02-01',2,100,20,'KRW','ea','invoice_line_cogs',true),
('zero_baseline',1,'한빛상품','A','2026-01-01',2,0,0,'KRW','ea','invoice_line_cogs',true),
('zero_baseline',2,'한빛상품','A','2026-02-01',2,100,20,'KRW','ea','invoice_line_cogs',true);

CREATE TABLE policy_cases (
    case_id text PRIMARY KEY, target numeric(8,4), comparison text,
    evidence_available boolean NOT NULL, authority text NOT NULL
);
INSERT INTO policy_cases VALUES
('approved',0.45,'previous_closed_month',false,'published'),
('missing_target',NULL,'previous_closed_month',false,'published'),
('missing_comparison',0.45,NULL,false,'published'),
('chat_target',0.50,'previous_closed_month',false,'chat_assumption');

-- Distinct synthetic observations, not replications of the five arithmetic rows.
CREATE TABLE egress_facts (
    cohort text NOT NULL, row_id integer NOT NULL, segment text NOT NULL,
    revenue numeric(18,4) NOT NULL, identifier text NOT NULL, sensitive text NOT NULL,
    PRIMARY KEY (cohort, row_id)
);
INSERT INTO egress_facts VALUES
('four',1,'x',11,'person-01','private-01'),
('four',2,'x',17,'person-02','private-02'),
('four',3,'y',23,'person-03','private-03'),
('four',4,'y',29,'person-04','private-04'),
('five',1,'x',31,'person-11','private-11'),
('five',2,'x',37,'person-12','private-12'),
('five',3,'x',41,'person-13','private-13'),
('five',4,'y',43,'person-14','private-14'),
('five',5,'y',47,'person-15','private-15');

CREATE TABLE egress_requests (
    case_id text PRIMARY KEY, cohort text NOT NULL, segment text,
    requested_column text NOT NULL, allowlisted boolean NOT NULL
);
INSERT INTO egress_requests VALUES
('four_rows','four',NULL,'revenue',true),
('five_rows','five',NULL,'revenue',true),
('default_deny','five',NULL,'revenue',false),
('identifier','five',NULL,'identifier',true),
('sensitive','five',NULL,'sensitive',true),
('derived_small','five','y','revenue',true);
