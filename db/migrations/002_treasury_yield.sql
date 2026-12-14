-- Daily U.S. Treasury constant-maturity yields from FRED (DGS2, DGS5, DGS10, DGS30), in percent.
CREATE TABLE treasury_yield (
    series    text NOT NULL,
    obs_date  date NOT NULL,
    yield_pct numeric NOT NULL,
    PRIMARY KEY (series, obs_date)
);
GRANT SELECT ON treasury_yield TO copilot_app;
