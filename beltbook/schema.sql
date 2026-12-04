CREATE TABLE IF NOT EXISTS settings(version INTEGER PRIMARY KEY, t0 TEXT NOT NULL, seq INTEGER);
CREATE TABLE IF NOT EXISTS topologies(version INTEGER PRIMARY KEY, count INTEGER NOT NULL,
 length TEXT NOT NULL, travel TEXT NOT NULL, seq INTEGER);
CREATE TABLE IF NOT EXISTS splices(id TEXT PRIMARY KEY, topology INTEGER UNIQUE REFERENCES topologies,
 parent TEXT REFERENCES splices, status TEXT NOT NULL, refit_seq INTEGER);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, setting INTEGER REFERENCES settings,
 topology INTEGER REFERENCES topologies, splice TEXT REFERENCES splices, speed TEXT NOT NULL,
 start_seq INTEGER NOT NULL, stop_seq INTEGER, evidence TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1), schema_version INTEGER NOT NULL,
 tick INTEGER NOT NULL, seq INTEGER NOT NULL, ring_rev INTEGER NOT NULL, stock_rev INTEGER NOT NULL,
 seeded INTEGER NOT NULL, locked INTEGER NOT NULL, setting INTEGER REFERENCES settings,
 topology INTEGER REFERENCES topologies, splice TEXT REFERENCES splices, run TEXT REFERENCES runs);
CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, payload TEXT NOT NULL, receipt TEXT NOT NULL,
 command TEXT NOT NULL, object TEXT NOT NULL, action TEXT NOT NULL, accepted INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL,
 payload TEXT NOT NULL, receipt TEXT NOT NULL, command TEXT NOT NULL, object TEXT NOT NULL,
 tick INTEGER NOT NULL, retry_of TEXT REFERENCES requests);
CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, origin TEXT NOT NULL, base TEXT NOT NULL,
 tracer TEXT NOT NULL, consumed INTEGER NOT NULL, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS piles(id TEXT PRIMARY KEY, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS layers(id TEXT PRIMARY KEY, pile TEXT REFERENCES piles, ordinal INTEGER NOT NULL,
 revision INTEGER NOT NULL, base TEXT NOT NULL, tracer TEXT NOT NULL, closed INTEGER NOT NULL,
 seq INTEGER NOT NULL, UNIQUE(pile,ordinal));
CREATE TABLE IF NOT EXISTS packets(id TEXT PRIMARY KEY, status TEXT NOT NULL, base TEXT NOT NULL,
 tracer TEXT NOT NULL, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS lineage(id INTEGER PRIMARY KEY, layer TEXT REFERENCES layers,
 packet TEXT REFERENCES packets, from_layer TEXT REFERENCES layers, from_packet TEXT REFERENCES packets,
 source TEXT REFERENCES sources, base TEXT NOT NULL, tracer TEXT NOT NULL, seq INTEGER NOT NULL,
 CHECK ((layer IS NULL) != (packet IS NULL)),
 CHECK ((from_layer IS NOT NULL)+(from_packet IS NOT NULL)+(source IS NOT NULL)=1));
CREATE TABLE IF NOT EXISTS cells(id TEXT PRIMARY KEY, station INTEGER UNIQUE, packet TEXT UNIQUE REFERENCES packets,
 introduced INTEGER NOT NULL REFERENCES topologies, retired INTEGER REFERENCES topologies);
CREATE TABLE IF NOT EXISTS topology_cells(topology INTEGER REFERENCES topologies, cell TEXT REFERENCES cells,
 station INTEGER NOT NULL, PRIMARY KEY(topology,cell), UNIQUE(topology,station));
CREATE TABLE IF NOT EXISTS gates(id TEXT PRIMARY KEY, station INTEGER UNIQUE, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS gate_rules(gate TEXT REFERENCES gates, version INTEGER NOT NULL,
 opened INTEGER NOT NULL, lo TEXT NOT NULL, hi TEXT NOT NULL, seq INTEGER, PRIMARY KEY(gate,version));
CREATE TABLE IF NOT EXISTS steps(seq INTEGER PRIMARY KEY, run TEXT REFERENCES runs, tick INTEGER NOT NULL,
 topology INTEGER REFERENCES topologies, assessment TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS passages(id INTEGER PRIMARY KEY, seq INTEGER REFERENCES steps,
 substep INTEGER NOT NULL, packet TEXT REFERENCES packets, cell TEXT REFERENCES cells,
 gate TEXT NOT NULL, rule INTEGER NOT NULL, result TEXT NOT NULL,
 FOREIGN KEY(gate,rule) REFERENCES gate_rules(gate,version));
CREATE TABLE IF NOT EXISTS deliveries(packet TEXT PRIMARY KEY REFERENCES packets, passage INTEGER UNIQUE REFERENCES passages,
 base TEXT NOT NULL, tracer TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recoveries(packet TEXT PRIMARY KEY REFERENCES packets, cell TEXT REFERENCES cells,
 station INTEGER NOT NULL, destination TEXT NOT NULL, topology INTEGER REFERENCES topologies,
 seq INTEGER NOT NULL, base TEXT NOT NULL, tracer TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cuts(topology INTEGER PRIMARY KEY REFERENCES topologies, previous INTEGER REFERENCES topologies,
 old_splice TEXT REFERENCES splices, new_splice TEXT REFERENCES splices, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS plans(id TEXT NOT NULL, seq INTEGER PRIMARY KEY, proposal TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS movements(seq INTEGER REFERENCES steps, substep INTEGER NOT NULL,
 cell TEXT REFERENCES cells, from_station INTEGER NOT NULL, to_station INTEGER NOT NULL,
 packet TEXT REFERENCES packets, PRIMARY KEY(seq,substep,cell));
CREATE INDEX IF NOT EXISTS request_action ON requests(action);
CREATE INDEX IF NOT EXISTS passage_packet ON passages(packet);
CREATE INDEX IF NOT EXISTS movement_cell ON movements(cell);

-- 离线电耗核销：启用标记、逐子步机械功基线、区间表计表单与核销签单
CREATE TABLE IF NOT EXISTS energy_book(id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
 default_mode TEXT NOT NULL CHECK(default_mode IN ('segment','joint')),
 enabled_seq INTEGER, enabled_tick INTEGER);
CREATE TABLE IF NOT EXISTS energy_substeps(id INTEGER PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id),
 seq INTEGER NOT NULL REFERENCES steps(seq), substep INTEGER NOT NULL, ordinal INTEGER NOT NULL,
 duration TEXT NOT NULL, power TEXT NOT NULL, work TEXT NOT NULL, load_mass TEXT NOT NULL,
 UNIQUE(run,ordinal), UNIQUE(seq,substep));
CREATE TABLE IF NOT EXISTS energy_forms(id TEXT PRIMARY KEY, seq INTEGER NOT NULL, run TEXT NOT NULL
 REFERENCES runs(id), from_ordinal INTEGER NOT NULL, to_ordinal INTEGER NOT NULL, joules TEXT NOT NULL,
 action_id TEXT NOT NULL, tick INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS energy_vouchers(id TEXT PRIMARY KEY, seq INTEGER NOT NULL, run TEXT NOT NULL
 REFERENCES runs(id), mode TEXT NOT NULL CHECK(mode IN ('segment','joint')), ordinal INTEGER,
 from_ordinal INTEGER, to_ordinal INTEGER, amount TEXT NOT NULL, basis_form TEXT REFERENCES energy_forms(id),
 basis TEXT NOT NULL, request_id TEXT NOT NULL, action_id TEXT NOT NULL, tick INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS energy_substep_run ON energy_substeps(run);
CREATE INDEX IF NOT EXISTS energy_form_run ON energy_forms(run);
CREATE INDEX IF NOT EXISTS energy_voucher_run ON energy_vouchers(run);
CREATE INDEX IF NOT EXISTS energy_voucher_form ON energy_vouchers(basis_form);
