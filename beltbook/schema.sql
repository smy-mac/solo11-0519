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

-- Tension verification business. Tables are added idempotently; ledgers without
-- a verification program keep their original start workflow unchanged.
CREATE TABLE IF NOT EXISTS verify_programs(id INTEGER PRIMARY KEY CHECK(id=1),
 enabled INTEGER NOT NULL, tight_gauge TEXT NOT NULL, slack_gauge TEXT NOT NULL,
 created_seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS verifications(id TEXT NOT NULL, revision INTEGER NOT NULL,
 status TEXT NOT NULL, supersedes TEXT, action_limit INTEGER NOT NULL,
 tight_span TEXT NOT NULL, slack_span TEXT NOT NULL, permitted TEXT NOT NULL,
 initial_setting INTEGER NOT NULL, initial_topology INTEGER NOT NULL,
 initial_splice TEXT NOT NULL, initial_cells TEXT NOT NULL, plan TEXT,
 cert_tight TEXT, cert_slack TEXT, cert_seq INTEGER,
 cert_topology INTEGER, cert_splice TEXT, detail TEXT, seq INTEGER NOT NULL,
 PRIMARY KEY(id,revision));
CREATE TABLE IF NOT EXISTS trial_steps(verification TEXT NOT NULL, revision INTEGER NOT NULL,
 ordinal INTEGER NOT NULL, kind TEXT NOT NULL, expected TEXT NOT NULL,
 done_seq INTEGER, PRIMARY KEY(verification,revision,ordinal));
CREATE TABLE IF NOT EXISTS trial_points(verification TEXT NOT NULL, revision INTEGER NOT NULL,
 ordinal INTEGER NOT NULL, signature TEXT NOT NULL, setting INTEGER NOT NULL,
 packets TEXT NOT NULL, tight TEXT NOT NULL, slack TEXT NOT NULL,
 PRIMARY KEY(verification,revision,ordinal));
CREATE TABLE IF NOT EXISTS trial_samples(verification TEXT NOT NULL, revision INTEGER NOT NULL,
 point_ordinal INTEGER NOT NULL, gauge TEXT NOT NULL, reading TEXT NOT NULL,
 state TEXT NOT NULL, seq INTEGER NOT NULL,
 PRIMARY KEY(verification,revision,point_ordinal,gauge));
CREATE TABLE IF NOT EXISTS trial_runs(run TEXT PRIMARY KEY REFERENCES runs,
 verification TEXT NOT NULL, revision INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS trial_sample_lookup ON trial_samples(verification,revision);
