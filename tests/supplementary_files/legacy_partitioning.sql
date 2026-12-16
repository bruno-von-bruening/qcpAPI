-- Empty legacy definitions from the first_try SQLite database.
CREATE TABLE partitioning (
    status INTEGER NOT NULL,
    timestamp FLOAT NOT NULL,
    side_result_from VARCHAR NOT NULL,
    id INTEGER NOT NULL PRIMARY KEY,
    code_tag VARCHAR NOT NULL REFERENCES code (tag),
    grid_id VARCHAR REFERENCES grid_setup (grid_hash),
    wave_function_id VARCHAR NOT NULL REFERENCES wave_function (id),
    method VARCHAR NOT NULL,
    family VARCHAR NOT NULL,
    settings VARCHAR NOT NULL,
    CONSTRAINT uq_partitioning_job UNIQUE (wave_function_id, method, settings, grid_id, code_tag),
    CONSTRAINT uq_partitioning_id_family UNIQUE (id, family),
    CONSTRAINT ck_partitioning_method_family CHECK (
        (method IN ('MBIS','LISA','BSISA') AND family = 'stockholder') OR (method = 'GDMA' AND family = 'DMA')
    ),
    CONSTRAINT ck_partitioning_settings CHECK (
        json_type(settings) = 'object' AND json(settings) = settings AND json_type(settings, '$.basis') IS NOT 'null'
    )
);
CREATE UNIQUE INDEX uq_partitioning_without_grid
    ON partitioning (wave_function_id, method, settings, code_tag) WHERE grid_id IS NULL;
CREATE TRIGGER partitioning_sorted_settings BEFORE INSERT ON partitioning
WHEN EXISTS (
    SELECT 1 FROM (
        SELECT key, lag(key) OVER (PARTITION BY parent ORDER BY id) AS previous_key
        FROM json_tree(NEW.settings) WHERE typeof(key) = 'text'
    ) WHERE key <= previous_key
)
BEGIN SELECT RAISE(ABORT, 'settings keys must be unique and sorted'); END;
CREATE TABLE isa_weights (
    coordinates_of_sites VARCHAR NOT NULL,
    types_of_sites VARCHAR NOT NULL,
    functions_per_site VARCHAR NOT NULL,
    decay_factors VARCHAR NOT NULL,
    decay_orders VARCHAR NOT NULL,
    normalizations VARCHAR NOT NULL,
    coefficients VARCHAR NOT NULL,
    initial_coefficients VARCHAR,
    id INTEGER NOT NULL PRIMARY KEY,
    family VARCHAR NOT NULL,
    CONSTRAINT ck_isa_parent CHECK (family = 'stockholder'),
    FOREIGN KEY(id, family) REFERENCES partitioning (id, family)
);
