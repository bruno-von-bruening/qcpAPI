"""SQLite partitioning layout before plain ISA and split settings hashes."""

PRE_ISA = """CREATE TABLE electrostatic_partitioning (
    status INTEGER NOT NULL,
    timestamp FLOAT NOT NULL,
    side_result_from VARCHAR NOT NULL,
    id INTEGER NOT NULL,
    code_tag VARCHAR NOT NULL,
    grid_id VARCHAR,
    wave_function_id VARCHAR NOT NULL,
    method VARCHAR NOT NULL,
    family VARCHAR NOT NULL,
    settings VARCHAR NOT NULL,
    settings_hash VARCHAR(32) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_partitioning_job UNIQUE (wave_function_id, method, settings, grid_id, code_tag),
    CONSTRAINT ck_partitioning_settings_hash CHECK (length(settings_hash) = 32 AND settings_hash NOT GLOB '*[^0-9a-f]*'),
    CONSTRAINT uq_partitioning_id_family UNIQUE (id, family),
    CONSTRAINT ck_partitioning_basis_case CHECK ((json_extract(settings, '$.basis') = lower(json_extract(settings, '$.basis')) OR instr(json_extract(settings, '$.basis'), '/') > 0 OR instr(json_extract(settings, '$.basis'), char(92)) > 0 OR substr(json_extract(settings, '$.basis'), 2, 1) = ':' OR lower(json_extract(settings, '$.basis')) LIKE '%.gbs' OR lower(json_extract(settings, '$.basis')) LIKE '%.bas' OR lower(json_extract(settings, '$.basis')) LIKE '%.basis') AND (json_extract(settings, '$.aux_basis') = lower(json_extract(settings, '$.aux_basis')) OR instr(json_extract(settings, '$.aux_basis'), '/') > 0 OR instr(json_extract(settings, '$.aux_basis'), char(92)) > 0 OR substr(json_extract(settings, '$.aux_basis'), 2, 1) = ':' OR lower(json_extract(settings, '$.aux_basis')) LIKE '%.gbs' OR lower(json_extract(settings, '$.aux_basis')) LIKE '%.bas' OR lower(json_extract(settings, '$.aux_basis')) LIKE '%.basis') AND (json_extract(settings, '$.atom_aux_basis') = lower(json_extract(settings, '$.atom_aux_basis')) OR instr(json_extract(settings, '$.atom_aux_basis'), '/') > 0 OR instr(json_extract(settings, '$.atom_aux_basis'), char(92)) > 0 OR substr(json_extract(settings, '$.atom_aux_basis'), 2, 1) = ':' OR lower(json_extract(settings, '$.atom_aux_basis')) LIKE '%.gbs' OR lower(json_extract(settings, '$.atom_aux_basis')) LIKE '%.bas' OR lower(json_extract(settings, '$.atom_aux_basis')) LIKE '%.basis')),
    CONSTRAINT ck_partitioning_method_family CHECK ((method IN ('mbis','lisa','bsisa','gisa') AND family = 'stockholder') OR (method = 'gdma' AND family = 'DMA')),
    CONSTRAINT ck_partitioning_settings CHECK (json_type(settings) = 'object' AND json(settings) = settings AND json_type(settings, '$.basis') IS NOT 'null'),
    FOREIGN KEY(code_tag) REFERENCES code (tag),
    FOREIGN KEY(grid_id) REFERENCES grid_setup (grid_hash),
    FOREIGN KEY(wave_function_id) REFERENCES wave_function (id)
)"""
